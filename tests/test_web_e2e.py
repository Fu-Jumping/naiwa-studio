from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWebE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.server = create_server(
            host="127.0.0.1",
            port=0,
            repo_root=REPO_ROOT,
            data_dir=Path(self._tmp.name) / "studio_data",
        )
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def test_studio_assets_works_and_multi_gen_end_to_end(self) -> None:
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
            page = ctx.new_page()
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

            page.goto(self.url, wait_until="networkidle")
            page.wait_for_timeout(300)

            # 1. Verify Asset Library (8 chars + 12 styles + category filters)
            page.locator(".sidebar-nav [data-view='assets']").click()
            page.wait_for_timeout(200)
            self.assertEqual(page.locator("#characters-grid .char-card").count(), 8)
            page.locator("#assets-tab-seg [data-asset-tab='styles']").click()
            page.wait_for_timeout(200)
            self.assertEqual(page.locator("#worlds-grid .world-card").count(), 12)
            page.locator("#style-cat-bar [data-style-cat='painting']").click()
            self.assertEqual(page.locator("#worlds-grid .world-card").count(), 2)
            page.locator("#style-cat-bar [data-style-cat='all']").click()

            # 2. Switch to Studio Workbench, pick demo channel + count 2 -> Generate real streaming 2-image pair!
            page.locator(".sidebar-nav [data-view='studio']").click()
            page.locator("#titlebar-layout-switch [data-layout='workbench']").click()
            page.wait_for_timeout(200)

            wb_fit = page.evaluate("""() => {
              const sw = document.querySelector('#wb-solid-bg-switch');
              const ft = document.querySelector('.wb-footer');
              return { swBottom: sw.getBoundingClientRect().bottom, ftTop: ft.getBoundingClientRect().top };
            }""")
            self.assertLess(wb_fit["swBottom"], wb_fit["ftTop"], f"Workbench solid-bg clipped: {wb_fit}")

            page.locator("#wb-channel-select").select_option("demo")
            page.locator("#wb-count-seg [data-gen-count='2']").click()
            page.locator("#wb-generate-btn").click()

            # Wait for 2 real generated cards to appear
            page.wait_for_function(
                "() => document.querySelectorAll('#batch-stage-grid .batch-item-card:not(.pending-slot)').length === 2",
                timeout=15000,
            )
            page.wait_for_timeout(300)

            # Switch to Focus View
            page.locator("#multi-view-seg [data-multi-view='focus']").click()
            self.assertFalse(page.locator("#multi-focus-stage").is_hidden())

            # 3. Verify Works Library renders all artworks without broken images
            page.locator(".sidebar-nav [data-view='works']").click()
            page.wait_for_timeout(250)
            self.assertGreaterEqual(page.locator("#works-grid .work-card").count(), 12)

            broken = page.evaluate("""() => [...document.querySelectorAll('img')]
              .filter(i => i.offsetParent !== null && (!i.complete || i.naturalWidth === 0))
              .map(i => i.getAttribute('src'))""")
            self.assertEqual(broken, [])

            ctx.close()
            browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")


if __name__ == "__main__":
    unittest.main()
